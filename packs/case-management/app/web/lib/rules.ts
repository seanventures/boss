/**
 * The screens' copy of the four-eyes rules (SPEC §5.3) and SLA colouring (§5.2).
 *
 * The API enforces these; the UI mirrors them so a button is disabled with the reason BEFORE
 * anyone presses it (AT-10, AT-11). One function answers for every approve button.
 */
import type { CaseDetail, CaseOutcome, Decision, Me, RiskBand, ScreeningHit } from "./api/types";

export type ApproveCheck =
  | { ok: true; label: string; routesOn: boolean }
  | { ok: false; reason: string };

export function canApprove(
  me: Me, decision: Decision, narrativeEditors: string[] = [], exposure = 0,
): ApproveCheck {
  if (decision.final_state !== "proposed") return { ok: false, reason: "Already decided" };
  const roles = new Set(me.roles);
  const approverRoles = roles.has("checker") || roles.has("mlro");
  if (roles.has("admin") && !approverRoles) return { ok: false, reason: "Admins cannot approve" };
  if (decision.maker_id === me.user_id) return { ok: false, reason: "You are the maker" };
  if (narrativeEditors.includes(me.user_id)) {
    return { ok: false, reason: "You are the maker (you edited the narrative)" };
  }
  if (decision.approvals.some((a) => a.approver_id === me.user_id)) {
    return { ok: false, reason: "You approved an earlier tier" };
  }
  if (!approverRoles) return { ok: false, reason: "Needs a checker" };
  if (decision.required_tier === "mlro" && !roles.has("mlro")) {
    return { ok: false, reason: "Needs the MLRO tier" };
  }
  const idx = decision.tiers.indexOf(decision.required_tier);
  const next = decision.tiers[idx + 1];
  if (next) return { ok: true, label: `Approve and route to ${tierName(next)}`, routesOn: true };
  // The tightest limit wins: above your personal ceiling a checker's approval routes on to MLRO.
  const overLimit = !roles.has("mlro") && me.max_exposure != null && exposure > me.max_exposure;
  if (overLimit) return { ok: true, label: "Approve and route to MLRO", routesOn: true };
  return { ok: true, label: "Approve", routesOn: false };
}

export function tierName(tier: "checker" | "mlro"): string {
  return tier === "mlro" ? "MLRO" : "Checker";
}

/** Outcomes a sanctions true match leaves open (SPEC §6.1.4, AT-14). */
const SANCTION_SAFE: CaseOutcome[] = ["escalate_mlro", "sar_filed", "str_filed", "exit_relationship"];

export function outcomeBlocked(outcome: CaseOutcome, hits: ScreeningHit[]): string | null {
  const sanction = hits.some((h) => h.list_name === "sanctions" && h.disposition === "true_match");
  if (sanction && !SANCTION_SAFE.includes(outcome)) return "Sanctions true match: escalate, SAR or exit only";
  return null;
}

/** Everything that stops a proposal, as the API would say it (SPEC §4.2 propose guard). */
export function proposeBlockers(c: CaseDetail): string[] {
  const out: string[] = [];
  const open = c.screening.filter((h) => h.disposition === "unreviewed").length;
  if (open) out.push(`${open} screening hit${open === 1 ? "" : "s"} need${open === 1 ? "s" : ""} a disposition`);
  const unsupported = c.narrative?.sentences.filter((s) => s.unsupported).length ?? 0;
  if (!c.narrative) out.push("Add a narrative");
  else if (unsupported) out.push(`${unsupported} unsupported sentence${unsupported === 1 ? "" : "s"} in the narrative`);
  if (c.state !== "investigating") out.push("Start the investigation first");
  return out;
}

export type SlaLevel = "ok" | "warn" | "breached";

export function slaLevel(startIso: string, dueIso: string, now: number, warnPct: number, breached = false): SlaLevel {
  if (breached) return "breached";
  const start = Date.parse(startIso);
  const due = Date.parse(dueIso);
  if (now >= due) return "breached";
  const pct = ((now - start) / Math.max(1, due - start)) * 100;
  return pct >= warnPct ? "warn" : "ok";
}

export const BAND_ORDER: Record<RiskBand, number> = { critical: 0, high: 1, medium: 2, low: 3 };
