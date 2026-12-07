/**
 * A FILE ITS CHECKS NEVER JUDGED (BOSSAPP-1593, gaps 5 and 6), said on the run page and on
 * every later approval card.
 *
 * The engine puts `checks_state` / `checks_problem` on a build step's output
 * (validators.checks_state) and `validation_notice` on the cards a run raises after it
 * (services/validation_notice). Before, a `.boss/validators.yaml` that did not parse was only
 * logged, and a checker that could not run sent the run to its merge "unvalidated" without a
 * word on the page or the card.
 */

export type ChecksNotice = {
  state: "config_error" | "unvalidated" | "error" | "unavailable";
  /** The label: "Checker settings broken", "Not validated here", "Not validated". */
  words: string;
  /** Why, and what to do, in the engine's words. */
  reason: string;
};

const WORDS: Record<ChecksNotice["state"], string> = {
  config_error: "Checker settings broken",
  unvalidated: "Not validated here",
  error: "Not validated",
  unavailable: "Validation notice unavailable",
};

const o = (v: unknown): Record<string, unknown> => (v && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : {});

function notice(state: unknown, reason: unknown, words?: unknown): ChecksNotice | null {
  if (state !== "config_error" && state !== "unvalidated" && state !== "error" && state !== "unavailable") return null;
  return { state, words: typeof words === "string" && words ? words : WORDS[state], reason: typeof reason === "string" ? reason : "" };
}

/** The run's notice from its steps: the LAST step that carries `checks_state` (a later build that
 *  passed clears an earlier one's). Null when every check judged its file. */
export function checksNoticeOf(steps: ReadonlyArray<{ output?: unknown; completed_at?: string | null }> | null | undefined): ChecksNotice | null {
  const withState = (steps ?? []).filter((s) => typeof o(s.output).checks_state === "string");
  if (!withState.length) return null;
  const last = [...withState].sort((a, b) => String(a.completed_at ?? "").localeCompare(String(b.completed_at ?? ""))).pop()!;
  const out = o(last.output);
  return notice(out.checks_state, out.checks_problem);
}

/** The notice a card's recommendation carries (`validation_notice`), or null. */
export function cardChecksNoticeOf(rec: Record<string, unknown> | null | undefined): ChecksNotice | null {
  const v = o(o(rec).validation_notice);
  return notice(v.state, v.reason, v.words);
}

/** One phrase for a card's line: "Not validated here: its program is not installed here". */
export function checksPhrase(n: ChecksNotice): string {
  const why = n.reason.replace(/^couldn't validate here:\s*/i, "").replace(/^the repository's checker settings are broken:\s*/i, "");
  return why ? `${n.words}: ${why}` : n.words;
}
