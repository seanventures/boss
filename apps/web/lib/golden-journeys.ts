import { apiWrite } from "./api-write";

/**
 * Govern › Journeys (BOSSAPP-1284/1285): the preview's golden journeys, today's result per
 * journey and host, and the consecutive green days the feature freeze waits for (5).
 * Reads GET /v1/golden-journeys; "Run now" is POST /v1/golden-journeys/run (assurance:run).
 */
export type JourneyStatus = "green" | "red" | "pending" | "not_run";

export type JourneyToday = {
  status: JourneyStatus; why?: string; verdict?: string | null; seconds?: number; runs?: number;
  at?: string | null; recorded_by?: string | null;
  /** run: this install's own run (counted); posted: sent by another caller (never counted). */
  source?: "run" | "posted" | null;
};

export type Journey = {
  id: string; title: string; ticket: string; modes: string[];
  pending: { waits_for: string; why: string } | null;
  today: Record<string, JourneyToday>;
};

export type ExecutiveJourneyRow = {
  id: string;
  runs: number;
  green: number;
  pass_rate: number | null;
  today_status: JourneyStatus;
};

export type ExecutiveCostTierRow = {
  tier: string;
  total_builds: number;
  merged_prs: number;
  real_cost_usd: number;
  cost_per_merged_pr_usd: number | null;
};

export type ExecutiveCostEngineRow = {
  engine: string;
  label: string;
  total_builds: number;
  merged_prs: number;
  real_cost_usd: number;
  cost_per_merged_pr_usd: number | null;
};

export type ExecutiveScorecard = {
  window_days: number;
  project_id: string | null;
  generated_at?: string;
  builds_total: number;
  prs_opened: number;
  prs_merged: number;
  first_pass_merged: number;
  first_pass_pr_merge_rate: number | null;
  pr_merge_rate: number | null;
  median_time_to_pr_s: number | null;
  median_time_to_pr_min: number | null;
  acceptance_passed: number;
  acceptance_total: number;
  acceptance_pass_rate: number | null;
  golden_journeys: {
    core_total: number;
    streak_days: number;
    needed_days: number;
    freeze_lifted: boolean;
    runs_total: number;
    runs_green: number;
    pass_rate_j1_j9: number | null;
    today_green_count: number;
    hosts: string[];
    per_journey: ExecutiveJourneyRow[];
  };
  real_cost_per_merged_pr: {
    real_cost_usd: number;
    merged_prs: number;
    cost_per_merged_pr_usd: number | null;
    by_tier: ExecutiveCostTierRow[];
    by_engine: ExecutiveCostEngineRow[];
  };
};

export type JourneysView = {
  today: string; hosts: string[]; green_days: number; needed: number; freeze_lifted: boolean;
  journeys: Journey[]; pending: { id: string; waits_for: string; why: string }[];
  history: { day: string; green: boolean; short: string[] }[];
  schedule: { at_time: string; timezone: string; next_wake_at: string | null } | null;
  running: boolean;
  fixture_project: string | null;
  scorecard?: ExecutiveScorecard | null;
};

export const STATUS_WORDS: Record<JourneyStatus, string> = {
  green: "Green", red: "Red", pending: "Pending", not_run: "Not run",
};

/** The counter in a few words: "3 of 5 green days", "Freeze lifted". */
export function counterWords(v: Pick<JourneysView, "green_days" | "needed" | "freeze_lifted">): string {
  if (v.freeze_lifted) return "Freeze lifted";
  return `${v.green_days} of ${v.needed} green day${v.needed === 1 ? "" : "s"}`;
}

/** Who wrote a row, said on its chip: the install's own run, or someone's posted result. */
export function recordedWords(t: JourneyToday): string {
  if (!t.recorded_by) return "";
  return t.source === "posted" ? `posted by ${t.recorded_by}, not counted` : `run by ${t.recorded_by}`;
}

/** Why today is not green yet, shortest first: pending journeys, then reds, then not run. */
export function todayShort(v: JourneysView): string {
  const rank: Record<JourneyStatus, number> = { pending: 0, red: 1, not_run: 2, green: 3 };
  const bad = v.journeys.flatMap((j) => Object.values(j.today).map((t) => ({ id: j.id, s: t.status })))
    .filter((x) => x.s !== "green");
  if (!bad.length) return "Every journey green today";
  const count = (s: JourneyStatus) => new Set(bad.filter((x) => x.s === s).map((x) => x.id)).size;
  return (["pending", "red", "not_run"] as JourneyStatus[])
    .sort((a, b) => rank[a] - rank[b])
    .map((s) => (count(s) ? `${count(s)} ${STATUS_WORDS[s].toLowerCase()}` : ""))
    .filter(Boolean).join(" · ");
}

export const JOURNEYS_PATH = "/v1/golden-journeys";
export const SCORECARD_PATH = "/v1/golden-journeys/scorecard";

export function formatScoreRate(value: number | null | undefined): string {
  if (value === null || value === undefined || Number.isNaN(value)) return "—";
  return `${Math.round(value * 100)}%`;
}

export function formatScoreMinutes(value: number | null | undefined): string {
  if (value === null || value === undefined || Number.isNaN(value)) return "—";
  return `${value.toFixed(1)} min`;
}

export function formatScoreUsd(value: number | null | undefined): string {
  if (value === null || value === undefined || Number.isNaN(value)) return "—";
  return `$${value.toFixed(2)}`;
}

/** For usePolledRead against GET /v1/golden-journeys/scorecard. */
export function polledExecutiveScorecard(windowDays = 30, projectId?: string) {
  const params = new URLSearchParams({ window_days: String(windowDays) });
  if (projectId) params.set("project_id", projectId);
  return async (_etag: string | null, signal: AbortSignal) => {
    try {
      const r = await fetch(`${SCORECARD_PATH}?${params.toString()}`, { cache: "no-store", signal });
      const body = await r.json().catch(() => ({}));
      if (!r.ok) {
        return { ok: false as const, status: r.status,
                 error: String((body as { message?: string }).message ?? `BOSS answered ${r.status}`) };
      }
      return { ok: true as const, data: body as ExecutiveScorecard, etag: null };
    } catch (e) {
      if ((e as Error)?.name === "AbortError") return { ok: false as const, error: "aborted" };
      return { ok: false as const, error: "Can't reach BOSS" };
    }
  };
}

/** For usePolledRead. */
export function polledJourneys() {
  return async (_etag: string | null, signal: AbortSignal) => {
    try {
      const r = await fetch(JOURNEYS_PATH, { cache: "no-store", signal });
      const body = await r.json().catch(() => ({}));
      if (!r.ok) {
        return { ok: false as const, status: r.status,
                 error: String((body as { message?: string }).message ?? `BOSS answered ${r.status}`) };
      }
      return { ok: true as const, data: body as JourneysView, etag: null };
    } catch (e) {
      if ((e as Error)?.name === "AbortError") return { ok: false as const, error: "aborted" };
      return { ok: false as const, error: "Can't reach BOSS" };
    }
  };
}

export type RunResult = { ok: true; started: string[]; note?: string } | { ok: false; error: string };

/** Start today's run now (all journeys, in the operator's fixture project). One press, one run. */
export async function runJourneysNow(): Promise<RunResult> {
  try {
    const r = await apiWrite("/v1/golden-journeys/run", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    }, { press: { scope: "golden-journeys", label: "Run now" } });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) return { ok: false, error: String((body as { message?: string }).message ?? `BOSS answered ${r.status}`) };
    return { ok: true, started: (body as { started?: string[] }).started ?? [], note: (body as { note?: string }).note };
  } catch {
    return { ok: false, error: "Can't reach BOSS" };
  }
}
