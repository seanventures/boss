/** Short labels for the screens; the long form goes in a tooltip or an aria-label. */
import type { AttestationStatus, RowStatus } from "./api/types";

export const ROW_STATUS: Record<RowStatus, { label: string; tip: string }> = {
  gap: { label: "Gap", tip: "No approved control, or an open gap" },
  exception: { label: "Exception", tip: "The owner attested the control did not operate; open until closed" },
  overdue: { label: "Overdue", tip: "The attestation is past its due date" },
  unowned: { label: "No owner", tip: "No control owner is assigned" },
  pending: { label: "Pending", tip: "Open for attestation, not yet due" },
  attested: { label: "Attested", tip: "Attested for the period that just ended" },
};

export const ATT_STATUS: Record<AttestationStatus, string> = {
  open: "Open", pending_review: "Awaiting review", returned: "Returned", exception: "Exception", attested: "Attested",
};

export const LEVEL_NAME: Record<number, string> = { 1: "Owner notified", 2: "Manager", 3: "Compliance lead" };

export function fmtDate(iso: string | null | undefined): string {
  if (!iso) return "–";
  return iso.slice(0, 10);
}

export function daysLate(due: string, today: Date = new Date()): number {
  const d = Date.parse(due + (due.length === 10 ? "T00:00:00Z" : ""));
  return Math.max(0, Math.floor((today.getTime() - d) / 86_400_000));
}

export function shortHash(h: string | null | undefined): string {
  return h ? h.slice(0, 12) : "–";
}
