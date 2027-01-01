/**
 * The one place the wire meets the screens' types. The case-core API (feat/p2-case-core) wraps
 * lists in envelopes and names a few fields its own way; each reader here takes either that
 * shape or the SPEC-shaped one, so the screens never see the difference.
 */
import type { Alert, Page, Queue, RiskBand } from "./types";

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
