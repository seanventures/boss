/**
 * The case-core API's shapes, as the web app reads them (SPEC §3, §4, §5, §8).
 *
 * Source of truth: the pack's SPEC.md until the case-core API skeleton lands; every shape the
 * screens read is here, so switching to the API's generated types is one file.
 */

export type Role = "analyst" | "investigator" | "checker" | "mlro" | "qa" | "auditor" | "admin";

/** Roles that work cases; only these may unmask PII (SPEC §7.3). */
export const CASE_ROLES: readonly Role[] = ["analyst", "investigator", "checker", "mlro"];

export type RiskBand = "low" | "medium" | "high" | "critical";

export type AlertType = "aml_tm" | "fraud_card" | "fraud_payment" | "kyc_review" | "screening";

export type AlertState =
  | "new" | "queued" | "in_triage" | "pending_fp_approval" | "closed_fp" | "promoted";

export type CaseState =
  | "open" | "investigating" | "escalated" | "pending_approval" | "approved"
  | "sar_drafting" | "sar_ready" | "sar_filed" | "closed";

export type Priority = "P1" | "P2" | "P3" | "P4";

export type CaseOutcome =
  | "no_action" | "false_positive" | "risk_rating_changed" | "exit_relationship"
  | "sar_filed" | "str_filed" | "referred_fraud_ops" | "escalate_mlro";

export type Me = {
  user_id: string;
  display_name: string;
  roles: Role[];
  /** user | agent | service (an agent identity never decides, SPEC §6.4). */
  kind?: string;
  /** The personal approval ceiling in the base currency (SPEC §5.3), if any. */
  max_exposure?: number | null;
};

export type Branding = {
  org_name: string;
  logo_url?: string | null;
  primary_color: string;
  evidence_footer: string;
};

export type ReasonCode = { code: string; label: string; applies_to: string[] };

export type ChecklistItem = { id: string; label: string; required_for_outcomes: CaseOutcome[] };

/** What the overlay lets the screens know (SPEC §9). */
export type UiConfig = {
  branding: Branding;
  timezone: string;
  base_currency: string;
  role_names: Partial<Record<Role, string>>;
  reason_codes: ReasonCode[];
  outcomes: { id: CaseOutcome; label: string }[];
  case_checklist: ChecklistItem[];
  qa_checklist: { id: string; label: string }[];
  sla_warn_at_pct: number;
  /** `ai.enabled`: off, the assistant hides and every manual path stays. */
  ai_enabled: boolean;
};

export type Queue = {
  queue_id: string;
  name: string;
  alert_types: AlertType[];
  open_count: number;
  oldest_age_hours: number;
  breaching_4h: number;
  clearance_per_hour: number;
};

export type Alert = {
  alert_id: string;
  type: AlertType;
  typology_ids: string[];
  subject_customer_id: string;
  /** Masked by the server unless this viewer unmasked it (SPEC §7.3). */
  subject_display: string;
  amount_total: number;
  currency: string;
  risk_score: number;
  risk_band: RiskBand;
  queue_id: string;
  state: AlertState;
  assignee_id: string | null;
  assignee_display?: string | null;
  ingested_at: string;
  sla_due_at: string;
  breached: boolean;
  case_id: string | null;
};

export type AlertFilters = {
  queue_id?: string;
  state?: AlertState | "open";
  band?: RiskBand;
  type?: AlertType;
  assignee?: "me" | "unassigned";
  q?: string;
};

export type Page<T> = { items: T[]; total: number };

export type AlertAction =
  | "claim" | "assign" | "release" | "close_fp" | "approve" | "return" | "promote" | "link_case"
  | "reopen";

export type CaseAction =
  | "start" | "escalate" | "mark_ready" | "record_filing" | "withdraw" | "close" | "reopen";

export type Customer = {
  customer_id: string;
  type: "individual" | "business";
  display_name: string;
  masked: boolean;
  segment: string;
  country: string;
  kyc_risk_rating: "low" | "medium" | "high";
  pep_status: "none" | "domestic" | "foreign" | "rca";
  last_kyc_review: string;
  occupation?: string | null;
};

export type Account = {
  account_id: string;
  product: string;
  currency: string;
  number_masked: string;
  status: string;
  opened_on: string;
};

export type Transaction = {
  txn_id: string;
  account_id: string;
  booked_at: string;
  amount: number;
  currency: string;
  direction: "in" | "out";
  channel: "wire" | "card" | "cash" | "ach" | "internal";
  counterparty: string;
  country: string;
  memo: string;
  flagged: boolean;
};

export type GraphNode = { id: string; label: string; kind: "customer" | "counterparty" | "account" | "device" | "address" };
export type GraphEdge = { id: string; from: string; to: string; label: string };

export type Disposition = "unreviewed" | "true_match" | "possible" | "false_match";

export type ScreeningHit = {
  hit_id: string;
  subject: string;
  list_name: "sanctions" | "pep" | "adverse_media";
  matched_name: string;
  match_score: number;
  disposition: Disposition;
  disposition_reason?: string | null;
  dispositioned_by?: string | null;
};

export type Note = {
  note_id: string;
  body: string;
  author: string;
  at: string;
  visibility: "team" | "mlro_only";
};

export type Attachment = {
  attachment_id: string;
  filename: string;
  size: number;
  sha256: string;
  data_class: "P" | "C" | "I";
  uploaded_by: string;
  at: string;
  malware_scan: "pending" | "clean" | "infected";
};

export type CitationSource = "txn" | "kyc" | "edge" | "hit" | "note" | "attachment" | "precedent";

export type Citation = { n: number; source_type: CitationSource; source_id: string; excerpt: string };

export type NarrativeSentence = { text: string; citations: number[]; unsupported: boolean };

export type Narrative = {
  version: number;
  sentences: NarrativeSentence[];
  citations: Citation[];
  produced_by: string;
  model_id: string | null;
  /** "AI draft, not reviewed" until a person edits or accepts it (SPEC §6.4). */
  accepted: boolean;
  edited_by: string[];
};

export type Verdict = "approve" | "return" | "reject";

export type Approval = { approver_id: string; approver_display: string; tier: string; verdict: Verdict; comment: string; at: string };

export type Decision = {
  decision_id: string;
  kind: "fp_close" | "case_outcome" | "risk_rating_change" | "sar_filing" | "reopen";
  proposed_outcome: CaseOutcome;
  reason_code: string;
  maker_id: string;
  maker_display: string;
  made_at: string;
  /** The tier this decision now waits on ("checker" | "mlro"). */
  required_tier: "checker" | "mlro";
  /** Every tier the limits matrix requires, in order. */
  tiers: ("checker" | "mlro")[];
  limit_rule: string;
  approvals: Approval[];
  final_state: "proposed" | "approved" | "returned" | "rejected";
};

export type Clock = { due_at: string; label: string };

export type CaseDetail = {
  case_id: string;
  case_type: "aml" | "fraud" | "kyc";
  state: CaseState;
  priority: Priority;
  exposure_amount: number;
  currency: string;
  risk_band: RiskBand;
  owner_id: string;
  owner_display: string;
  typology_ids: string[];
  linked_alert_ids: string[];
  opened_at: string;
  sla: Clock;
  /** Present only when the viewer may know a SAR clock runs (tipping-off, SPEC §7.3). */
  sar_deadline?: Clock | null;
  customer: Customer;
  accounts: Account[];
  transactions: Transaction[];
  graph: { nodes: GraphNode[]; edges: GraphEdge[] };
  screening: ScreeningHit[];
  notes: Note[];
  attachments: Attachment[];
  narrative: Narrative | null;
  decisions: Decision[];
  /** Who edited the narrative: each counts as a maker (SPEC §5.3, AT-11). */
  narrative_editor_ids: string[];
  /** The moves the API would accept from this viewer now (case-core's allowed_actions). */
  allowed_actions: string[];
  legal_hold: boolean;
};

export type ProposeDecision = {
  proposed_outcome: CaseOutcome;
  reason_code: string;
  checklist: Record<string, boolean>;
};

export type SarField = { key: string; label: string; value: string; required: boolean; multiline?: boolean; source?: string | null };

export type SarReport = {
  sar_id: string;
  case_id: string;
  template: string;
  state: "draft" | "ready" | "filed" | "withdrawn";
  fields: SarField[];
  external_ref: string | null;
  filed_at: string | null;
};

export type EvidencePack = {
  pack_id: string;
  case_id: string;
  version: number;
  built_at: string;
  manifest_sha256: string;
  superseded_by: string | null;
  sections: { n: number; title: string; summary: string }[];
  files: { path: string; sha256: string; size: number }[];
};

export type VerifyResult = { valid: boolean; detail: string };

export type Bucket = { label: string; value: number };

export type Dashboard = {
  range: { from: string; to: string };
  tiles: { key: string; label: string; value: string; hint: string; link: string }[];
  inflow: Bucket[];
  aging: Bucket[];
  funnel: Bucket[];
  outcomes: Bucket[];
  sla_by_queue: { queue: string; attainment_pct: number; breaches: number }[];
};

export type QaItem = {
  item_ref: string;
  kind: "alert" | "case";
  maker_display: string;
  closed_at: string;
  outcome: string;
  review: { result: "pass" | "pass_with_comments" | "fail"; score: number; reviewer: string } | null;
};

export type QaSample = { sample_id: string; period: string; rule: string; items: QaItem[] };

export type QaReviewInput = {
  item_ref: string;
  answers: Record<string, boolean>;
  result: "pass" | "pass_with_comments" | "fail";
  finding: string;
};

/** The API's refusal of a state move (SPEC §4: 409 with the moves that are allowed). */
export type Refusal = { status: number; reason: string; allowed?: string[] };
