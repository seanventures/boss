/**
 * The one place the wire meets the screens' types. The case-core API (feat/p2-case-core) wraps
 * lists in envelopes and names a few fields its own way; each reader here takes either that
 * shape or the SPEC-shaped one, so the screens never see the difference.
 */
import type {
  Alert, CaseDetail, CaseOutcome, ChecklistItem, Customer, Decision, Me, Note, Page, Queue,
  ReasonCode, RiskBand, Role, UiConfig,
} from "./types";

type Obj = Record<string, unknown>;
const isObj = (v: unknown): v is Obj => typeof v === "object" && v !== null && !Array.isArray(v);
const str = (v: unknown, d = "") => (typeof v === "string" ? v : d);
const num = (v: unknown, d = 0) => (typeof v === "number" && Number.isFinite(v) ? v : d);

function list(body: unknown, key: string): unknown[] {
  if (Array.isArray(body)) return body;
  if (isObj(body)) {
    if (Array.isArray(body[key])) return body[key] as unknown[];
    if (Array.isArray(body.items)) return body.items as unknown[];
  }
  return [];
}

export function readAlert(raw: unknown): Alert {
  const a = isObj(raw) ? raw : {};
  const subject = isObj(a.subject) ? a.subject : null;
  const sla = a.sla;
  return {
    alert_id: str(a.alert_id),
    type: str(a.type, "aml_tm") as Alert["type"],
    typology_ids: Array.isArray(a.typology_ids) ? a.typology_ids.map(String) : [],
    subject_customer_id: str(a.subject_customer_id),
    subject_display: str(a.subject_display) || str(subject?.display_name) || str(a.subject_customer_id),
    amount_total: num(typeof a.amount_total === "string" ? Number(a.amount_total) : a.amount_total),
    currency: str(a.currency),
    risk_score: num(a.risk_score),
    risk_band: str(a.risk_band, "low") as RiskBand,
    queue_id: str(a.queue_id),
    state: str(a.state, "queued") as Alert["state"],
    assignee_id: (a.assignee_id as string | null) ?? null,
    assignee_display: (a.assignee_display as string | null) ?? (a.assignee_id as string | null) ?? null,
    ingested_at: str(a.ingested_at) || str(a.created_at),
    sla_due_at: str(a.sla_due_at),
    breached: a.breached === true || sla === "red",
    case_id: (a.case_id as string | null) ?? null,
  };
}

export function readAlerts(body: unknown): Page<Alert> {
  const items = list(body, "alerts").map(readAlert);
  const total = isObj(body) && typeof body.total === "number" ? body.total : items.length;
  return { items, total };
}

export function readQueues(body: unknown): Queue[] {
  return list(body, "queues").map((raw) => {
    const q = isObj(raw) ? raw : {};
    return {
      queue_id: str(q.queue_id) || str(q.id),
      name: str(q.name),
      alert_types: Array.isArray(q.alert_types) ? (q.alert_types as Queue["alert_types"]) : [],
      open_count: num(q.open_count, num(q.open)),
      oldest_age_hours: num(q.oldest_age_hours),
      breaching_4h: num(q.breaching_4h, num(q.breaching_within_horizon)),
      clearance_per_hour: num(q.clearance_per_hour, num(q.clearance_rate_per_hour)),
    };
  });
}

const ROLES: Role[] = ["analyst", "investigator", "checker", "mlro", "qa", "auditor", "admin"];
const label = (id: string) => id.replace(/_/g, " ").replace(/^\w/, (c) => c.toUpperCase());
const OUTCOME_LABEL: Record<string, string> = {
  no_action: "Close, no action", false_positive: "Close as false positive",
  risk_rating_changed: "Change risk rating", exit_relationship: "Exit relationship",
  sar_filed: "Recommend SAR", str_filed: "Recommend STR", referred_fraud_ops: "Refer to fraud ops",
  escalate_mlro: "Escalate to MLRO",
};

/** case-core `GET /me`. */
export function readMe(raw: unknown): Me {
  const m = isObj(raw) ? raw : {};
  return {
    user_id: str(m.user_id),
    display_name: str(m.display_name) || str(m.user_id),
    roles: (Array.isArray(m.roles) ? m.roles : []).filter((r): r is Role => ROLES.includes(r as Role)),
    kind: str(m.kind, "user"),
    max_exposure: typeof m.max_exposure === "number" ? m.max_exposure : null,
  };
}

/**
 * case-core `GET /config` is `{version, values}`, the effective overlay by section
 * (branding, roles, limits, fields, forms, rules). The screens read only what they show.
 */
export function readUiConfig(raw: unknown): UiConfig {
  const values = isObj(raw) && isObj(raw.values) ? raw.values : isObj(raw) ? raw : {};
  const sec = (k: string): Obj => (isObj(values[k]) ? values[k] as Obj : {});
  const branding = sec("branding"), roles = sec("roles"), fields = sec("fields");
  const forms = sec("forms"), rules = sec("rules");
  const logo = str(branding.logo);
  const roleNames: UiConfig["role_names"] = {};
  for (const r of ROLES) {
    const n = str(roles[`${r}_display_name`]);
    if (n && n !== r) roleNames[r] = n;
  }
  const outcomes = (Array.isArray(fields.case_outcomes) ? fields.case_outcomes : []).map((o) => {
    if (isObj(o)) return { id: str(o.id) as CaseOutcome, label: str(o.label) || label(str(o.id)) };
    return { id: String(o) as CaseOutcome, label: OUTCOME_LABEL[String(o)] ?? label(String(o)) };
  });
  if (!outcomes.some((o) => o.id === "escalate_mlro")) {
    outcomes.push({ id: "escalate_mlro", label: OUTCOME_LABEL.escalate_mlro });
  }
  return {
    branding: {
      org_name: str(branding.org_name, "Case management"),
      // An asset reference ("asset:…") is not a URL the browser can load: the mark stands in.
      logo_url: /^(https?:|\/)/.test(logo) ? logo : null,
      primary_color: str(branding.primary_color, "#2457C5"),
      evidence_footer: str(branding.evidence_footer),
    },
    timezone: str(rules.org_timezone, "UTC"),
    base_currency: str(rules.org_base_currency, "USD"),
    role_names: roleNames,
    reason_codes: (Array.isArray(fields.alert_reason_codes) ? fields.alert_reason_codes : [])
      .filter(isObj).map((r) => ({ code: str(r.code), label: str(r.label) || str(r.code),
        applies_to: Array.isArray(r.applies_to) ? r.applies_to.map(String) : [] }) as ReasonCode),
    outcomes,
    case_checklist: (Array.isArray(forms.case_checklist) ? forms.case_checklist : []).filter(isObj)
      .map((c) => ({ id: str(c.id), label: str(c.label) || str(c.id),
        required_for_outcomes: Array.isArray(c.required_for_outcomes) ? c.required_for_outcomes.map(String) : [] }) as ChecklistItem),
    qa_checklist: (Array.isArray(rules.qa_checklist) ? rules.qa_checklist : [])
      .map((q) => isObj(q) ? { id: str(q.id), label: str(q.label) || str(q.id) } : { id: String(q), label: label(String(q)) }),
    sla_warn_at_pct: num(rules.sla_warn_at_pct, 75),
    ai_enabled: rules.ai_enabled !== false,
  };
}

const iso = (v: unknown) => (typeof v === "string" ? v : "");
const amount = (v: unknown) => (typeof v === "string" ? Number(v) || 0 : num(v));

/** The case's pending decision, from the fields case-core keeps on the case (maker, chain, tiers
 *  satisfied, approvers). The decisions stream's full record replaces it when it lands. */
function pendingDecision(c: Obj): Decision | null {
  const maker = str(c.maker_id);
  if (str(c.state) !== "pending_approval" || !maker) return null;
  const chain = (Array.isArray(c.approval_chain) ? c.approval_chain : []).map(String) as ("checker" | "mlro")[];
  const done = (Array.isArray(c.tiers_satisfied) ? c.tiers_satisfied : []).map(String);
  const approvers = (Array.isArray(c.approver_ids) ? c.approver_ids : []).map(String);
  const waiting = chain[done.length] ?? chain[chain.length - 1] ?? "checker";
  return {
    decision_id: str(c.decision_id) || `${str(c.case_id)}:pending`,
    kind: "case_outcome",
    proposed_outcome: str(c.proposed_outcome) as CaseOutcome,
    reason_code: str(c.reason_code),
    maker_id: maker, maker_display: maker, made_at: iso(c.updated_at),
    required_tier: waiting,
    tiers: chain.length ? chain : [waiting],
    limit_rule: `Approver chain: ${chain.join(" → ") || waiting}`,
    approvals: approvers.map((a, i) => ({ approver_id: a, approver_display: a, tier: done[i] ?? "checker",
      verdict: "approve" as const, comment: "", at: "" })),
    final_state: "proposed",
  };
}

/**
 * case-core `GET /cases/{id}`: the case record plus `clocks` and `allowed_actions`. The subject
 * comes from the linked alert's view and the notes from `/cases/{id}/notes`; the evidence
 * panels (transactions, graph, screening, narrative) fill from the investigator stream's routes.
 */
export function readCase(raw: unknown, extra: { currency: string; customer?: unknown; notes?: unknown }): CaseDetail {
  const c = isObj(raw) ? raw : {};
  const clocks = isObj(c.clocks) ? c.clocks : {};
  const sar = isObj(clocks.sar_deadline) ? clocks.sar_deadline : null;
  const cu = isObj(extra.customer) ? extra.customer : {};
  const decision = pendingDecision(c);
  const customer: Customer = {
    customer_id: str(cu.customer_id) || str((c.subject_customer_ids as unknown[] | undefined)?.[0]),
    type: str(cu.type, "individual") as Customer["type"],
    display_name: str(cu.display_name) || str((c.subject_customer_ids as unknown[] | undefined)?.[0], "Subject"),
    masked: cu.masked !== false,
    segment: str(cu.segment), country: str(cu.nationality) || str(cu.country),
    kyc_risk_rating: str(cu.kyc_risk_rating, "medium") as Customer["kyc_risk_rating"],
    pep_status: str(cu.pep_status, "none") as Customer["pep_status"],
    last_kyc_review: str(cu.last_kyc_review), occupation: (cu.occupation as string | null) ?? null,
  };
  const notes: Note[] = list(extra.notes, "notes").filter(isObj).map((n) => ({
    note_id: str(n.note_id), body: str(n.body), author: str(n.author) || str(n.created_by),
    at: iso(n.created_at) || iso(n.at), visibility: str(n.visibility, "team") as Note["visibility"],
  }));
  return {
    case_id: str(c.case_id),
    case_type: str(c.case_type, "aml") as CaseDetail["case_type"],
    state: str(c.state, "open") as CaseDetail["state"],
    priority: str(c.priority, "P3") as CaseDetail["priority"],
    exposure_amount: amount(c.exposure_amount),
    currency: extra.currency,
    risk_band: str(c.risk_band, "medium") as RiskBand,
    owner_id: str(c.owner_id),
    owner_display: str(c.owner_display) || str(c.owner_id) || "Unassigned",
    typology_ids: Array.isArray(c.typology_ids) ? c.typology_ids.map(String) : [],
    linked_alert_ids: Array.isArray(c.linked_alert_ids) ? c.linked_alert_ids.map(String) : [],
    opened_at: iso(c.opened_at),
    sla: { due_at: iso(clocks.sla_due_at) || iso(c.sla_due_at), label: `Case SLA (${str(c.priority)}, ${num(clocks.sla_days)} d)` },
    sar_deadline: sar ? { due_at: iso(sar.due_at), label: str(sar.label, "SAR deadline") } : null,
    customer,
    accounts: [], transactions: [], graph: { nodes: [], edges: [] }, screening: [],
    notes, attachments: [], narrative: null,
    decisions: decision ? [decision] : [],
    narrative_editor_ids: Array.isArray(c.narrative_editor_ids) ? c.narrative_editor_ids.map(String) : [],
    allowed_actions: Array.isArray(c.allowed_actions) ? c.allowed_actions.map(String) : [],
    legal_hold: c.legal_hold === true,
  };
}
