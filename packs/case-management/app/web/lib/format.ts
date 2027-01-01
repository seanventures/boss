/** Times show in `org.timezone` with UTC on hover (SPEC §11); money in the base currency. */

export function fmtTime(iso: string, tz: string): string {
  try {
    return new Intl.DateTimeFormat("en-GB", {
      timeZone: tz, day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit",
    }).format(new Date(iso));
  } catch {
    return iso;
  }
}

export function utcTitle(iso: string): string {
  return `${new Date(iso).toISOString().replace("T", " ").slice(0, 16)} UTC`;
}

export function fmtMoney(amount: number, currency: string): string {
  try {
    return new Intl.NumberFormat("en-US", { style: "currency", currency, maximumFractionDigits: 0 }).format(amount);
  } catch {
    return `${amount.toLocaleString("en-US")} ${currency}`;
  }
}

/** "5 h left", "2 d left", "3 h over". */
export function fmtRemaining(dueIso: string, now: number): string {
  const ms = Date.parse(dueIso) - now;
  const over = ms < 0;
  const hrs = Math.abs(ms) / 3600_000;
  const txt = hrs >= 48 ? `${Math.floor(hrs / 24)} d` : hrs >= 1 ? `${Math.floor(hrs)} h` : `${Math.max(1, Math.round(hrs * 60))} min`;
  return over ? `${txt} over` : `${txt} left`;
}

export function daysLeft(dueIso: string, now: number): number {
  return Math.ceil((Date.parse(dueIso) - now) / 86_400_000);
}

export const label = (s: string) => s.replace(/_/g, " ").replace(/^\w/, (c) => c.toUpperCase());
