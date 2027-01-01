/**
 * Setup, as the page server reads it: the landing rule and the rail badge.
 *
 * One GET /v1/setup per render (no network behind it on the API side). Any failure answers
 * "nothing to say" — the console never blocks its own render on the setup summary.
 */
import { API_URL, authHeaders } from "./client";
import { summarize, type SetupSummary } from "./setup-stepper";
import type { SetupView } from "./setup-types";

export { summarize, type SetupSummary };

/** The most a page render waits for Setup's summary. */
export const SUMMARY_TIMEOUT_MS = 1500;

export async function fetchSetupSummary(projectId: string): Promise<SetupSummary | null> {
  try {
    // TIME-BOXED: every console render asks this, and a render must never wait on it. A slow
    // or hung answer means "nothing to say" — no landing redirect, no badge — this time.
    const r = await fetch(`${API_URL}/v1/setup?project_id=${encodeURIComponent(projectId)}`, {
      headers: authHeaders({}), cache: "no-store", signal: AbortSignal.timeout(SUMMARY_TIMEOUT_MS),
    });
    if (!r.ok) return null;
    return summarize((await r.json()) as SetupView);
  } catch {
    return null;
  }
}

/** Where a sign-in with no `area` lands: Projects' first run (its friendly three-step checklist)
 *  while GitHub, a model or a first PR is missing (BOSSAPP-808); else the Command Center. NEVER
 *  Setup: a first screen of red "3 problems" and Broken accounts is not where anyone starts
 *  (first-run walk 2027-01-01), and it made the first page differ from load to load (Setup when
 *  the summary answered in time, the Command Center when it did not). What is left to set up is
 *  the first run's checklist and the rail's Setup badge. */
export function landingArea(requestedArea: string | undefined, summary: SetupSummary | null): string | null {
  if (requestedArea && requestedArea.trim()) return null;
  // GET STARTED IS PROJECTS' FIRST RUN NOW (BOSSAPP-914): the 3 steps, then the first project.
  if (summary && summary.get_started === true && summary.ready === false) return "projects";
  return null;
}
